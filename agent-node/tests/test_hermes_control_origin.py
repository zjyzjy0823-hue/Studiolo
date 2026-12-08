"""Pure contract checks: control discovery is a local port hint, not gateway configuration."""
import asyncio
import json
from types import SimpleNamespace
from unittest.mock import MagicMock, Mock

import pytest

from agent_node.adapters import hermes_ws


@pytest.mark.parametrize(("configured", "advertised", "expected_http", "expected_ws"), [
    ("ws://127.0.0.1:9119/api/ws", "http://127.0.0.1:5555",
     "http://127.0.0.1:5555", "ws://127.0.0.1:5555/api/ws"),
    ("ws://localhost:9119/hermes/api/ws", "http://localhost:5555/hermes/",
     "http://localhost:5555/hermes", "ws://localhost:5555/hermes/api/ws"),
    ("wss://[::1]:9119/hermes/api/ws", "https://[::1]:5555/hermes",
     "https://[::1]:5555/hermes", "wss://[::1]:5555/hermes/api/ws"),
])
def test_control_discovery_refreshes_only_the_port(tmp_path, monkeypatch, configured, advertised, expected_http, expected_ws):
    control = tmp_path / "fixture.sock"
    identify = Mock(return_value=advertised)
    monkeypatch.setattr(hermes_ws, "_control_identify", identify)
    adapter = hermes_ws.HermesWsAdapter((tmp_path,), ws_url=configured, control_socket=control)

    asyncio.run(adapter._refresh_control_origin())

    identify.assert_called_once_with(control)
    assert adapter._http_base == expected_http
    assert adapter._ws_url == expected_ws


@pytest.mark.parametrize(("configured", "advertised"), [
    ("ws://127.0.0.1:9119/api/ws", None),
    ("ws://127.0.0.1:9119/api/ws", "https://127.0.0.1:5555"),
    ("ws://localhost:9119/api/ws", "http://127.0.0.1:5555"),
    ("ws://127.0.0.1:9119/hermes/api/ws", "http://127.0.0.1:5555/other"),
    ("ws://127.0.0.1:9119/api/ws", "http://local-user@127.0.0.1:5555"),
    ("ws://127.0.0.1:9119/api/ws", "http://127.0.0.1:5555?unused=1"),
    ("ws://127.0.0.1:9119/api/ws", "http://127.0.0.1:5555?"),
    ("ws://127.0.0.1:9119/api/ws", "http://127.0.0.1:5555#"),
    ("ws://127.0.0.1:9119/api/ws", "http://127.0.0.1"),
    ("ws://127.0.0.1:9119/api/ws", "http://127.0.0.1:0"),
    ("ws://127.0.0.1:9119/api/ws", "http://127.0.0.1:65536"),
    ("ws://127.0.0.1:9119/api/ws", "http://127.0.0.1:invalid"),
    ("ws://127.0.0.1:9119/api/ws", "http://127.0.0.1:5555\n"),
    ("wss://[::1]:9119/api/ws", "https://[::1:5555"),
    ("wss://[::1]:9119/api/ws", "https://[::1]extra:5555"),
])
def test_mismatched_or_invalid_hint_preserves_configured_origin(tmp_path, monkeypatch, configured, advertised):
    monkeypatch.setattr(hermes_ws, "_control_identify", Mock(return_value=advertised))
    adapter = hermes_ws.HermesWsAdapter((tmp_path,), ws_url=configured, control_socket=tmp_path / "fixture.sock")
    before = adapter._http_base, adapter._ws_url

    asyncio.run(adapter._refresh_control_origin())

    assert (adapter._http_base, adapter._ws_url) == before


def test_failed_refresh_preserves_last_accepted_local_port(tmp_path, monkeypatch):
    identify = Mock(side_effect=["http://127.0.0.1:5555", OSError("unavailable"),
                                 "http://localhost:6666", "http://127.0.0.1:6666"])
    monkeypatch.setattr(hermes_ws, "_control_identify", identify)
    adapter = hermes_ws.HermesWsAdapter((tmp_path,), control_socket=tmp_path / "fixture.sock")

    async def refresh():
        for port in (5555, 5555, 5555, 6666):
            await adapter._refresh_control_origin()
            assert adapter._http_base == f"http://127.0.0.1:{port}"
            assert adapter._ws_url == f"ws://127.0.0.1:{port}/api/ws"

    asyncio.run(refresh())


@pytest.mark.parametrize(("configured", "socket_path"), [
    ("wss://gateway.example.invalid/hermes/api/ws", "fixture.sock"),
    ("ws://127.0.0.1:9119/api/ws", None),
])
def test_static_or_remote_configuration_does_not_consult_control_socket(tmp_path, monkeypatch, configured, socket_path):
    identify = Mock()
    monkeypatch.setattr(hermes_ws, "_control_identify", identify)
    adapter = hermes_ws.HermesWsAdapter((tmp_path,), ws_url=configured,
                                      control_socket=tmp_path / socket_path if socket_path else None)
    before = adapter._http_base, adapter._ws_url

    asyncio.run(adapter._refresh_control_origin())

    identify.assert_not_called()
    assert (adapter._http_base, adapter._ws_url) == before


@pytest.mark.parametrize("payload", [None, [], {"result": []}, {"result": "not-an-object"},
                                     {"result": {"api_origin": 5555}}])
def test_malformed_identify_shape_is_not_a_port_hint(tmp_path, monkeypatch, payload):
    wire = MagicMock()
    wire.__enter__.return_value = wire
    wire.recv.return_value = json.dumps(payload).encode() + b"\n"
    monkeypatch.setattr(hermes_ws, "socket", SimpleNamespace(
        AF_UNIX=object(), SOCK_STREAM=object(), socket=Mock(return_value=wire)))
    assert hermes_ws._control_identify(tmp_path / "fixture.sock") is None


def test_platform_without_unix_socket_support_keeps_static_address(tmp_path, monkeypatch):
    make_socket = Mock()
    monkeypatch.setattr(hermes_ws, "socket", SimpleNamespace(socket=make_socket))
    adapter = hermes_ws.HermesWsAdapter((tmp_path,), control_socket=tmp_path / "fixture.sock")

    asyncio.run(adapter._refresh_control_origin())

    assert adapter._http_base == "http://127.0.0.1:9119"
    make_socket.assert_not_called()
